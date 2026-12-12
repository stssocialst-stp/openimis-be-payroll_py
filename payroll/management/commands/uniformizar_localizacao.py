"""
Management command: uniformizar_localizacao

Informação geográfica dos agregados conforme o CSU 2026 (pedido DPSSF de 12/12/2026):
    - o distrito do Príncipe (Location tipo 'D' com o nome Príncipe ou Região Autónoma do Príncipe)
      passa a chamar-se RAP, como no CSU;
    - em cada membro activo, json_ext.distrito fica com o nome do distrito do agregado e
      json_ext.localidade com a localidade do CSU (json_ext.csu2026_agregado.localidade). São as chaves
      que os ecrãs do Ké-Nón mostram nas colunas «Distrito» e «Localidade»;
    - o json_ext do agregado é actualizado a partir do chefe (align_group).

Agregados sem dados do CSU ficam sem localidade e aparecem contados no relatório. Nada é apagado.

Uso:
    python manage.py uniformizar_localizacao --dry-run
    python manage.py uniformizar_localizacao --username admin
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from payroll import csu2026, csu2026_agregado

RAP = 'RAP'
PRINCIPE_KEYS = {'PRINCIPE', 'REGIAOAUTONOMADOPRINCIPE'}


class Command(BaseCommand):
    help = 'Distrito do Príncipe passa a RAP; distrito e localidade do CSU nos membros e agregados'

    def add_arguments(self, parser):
        parser.add_argument('--username', default='admin', help='Username openIMIS para auditoria')
        parser.add_argument('--dry-run', action='store_true', default=False, help='Simula sem gravar')

    def handle(self, *args, **options):
        from core.models import User
        from individual.models import Group
        from location.models import Location

        user = User.objects.filter(username=options['username']).first()
        if user is None:
            raise CommandError(f"Utilizador openIMIS não encontrado: {options['username']}")
        dry_run = options['dry_run']

        principe = [location for location in Location.objects.filter(type='D', validity_to__isnull=True)
                    if csu2026.normalize_key(location.name) in PRINCIPE_KEYS]
        if len(principe) > 1:
            raise CommandError(f"Mais do que um distrito do Príncipe: {[l.name for l in principe]}")
        renamed_from = principe[0].name if principe else None
        if principe and not dry_run:
            principe[0].name = RAP
            principe[0].save()

        stats = {'agregados': 0, 'agregados_alterados': 0, 'membros_alterados': 0,
                 'sem_localidade': 0, 'sem_distrito': 0}
        for group in Group.objects.filter(is_deleted=False).select_related('location').iterator(chunk_size=500):
            stats['agregados'] += 1
            district = self._district(group, principe)
            locality = csu2026.as_text(((group.json_ext or {}).get('csu2026_agregado') or {}).get('localidade'))
            if not district:
                stats['sem_distrito'] += 1
            if not locality:
                stats['sem_localidade'] += 1

            wanted = {key: value for key, value in ((csu2026.DISPLAY_DISTRICT, district),
                                                    (csu2026.DISPLAY_LOCALITY, locality)) if value}
            members = [gi.individual for gi in csu2026_agregado.active_members(group)
                       if any((gi.individual.json_ext or {}).get(k) != v for k, v in wanted.items())]
            if not members:
                continue
            stats['agregados_alterados'] += 1
            stats['membros_alterados'] += len(members)
            if dry_run:
                continue
            with transaction.atomic():
                for individual in members:
                    individual.json_ext = {**(individual.json_ext or {}), **wanted}
                    individual.save(user=user)
                csu2026_agregado.align_group(group, user)

        prefix = '[SIMULAÇÃO] ' if dry_run else ''
        if renamed_from:
            self.stdout.write(f"{prefix}Distrito renomeado: {renamed_from} → {RAP}")
        else:
            self.stdout.write(f"{prefix}Distrito do Príncipe: nenhum Location a renomear "
                              f"(já se chama {RAP} ou não existe)")
        self.stdout.write(f"{prefix}Agregados activos         : {stats['agregados']}")
        self.stdout.write(f"{prefix}Agregados alterados       : {stats['agregados_alterados']}")
        self.stdout.write(f"{prefix}Membros alterados         : {stats['membros_alterados']}")
        self.stdout.write(f"{prefix}Sem localidade do CSU     : {stats['sem_localidade']}")
        self.stdout.write(f"{prefix}Sem distrito (localização): {stats['sem_distrito']}")

    @staticmethod
    def _district(group, principe):
        name = csu2026.district_name(group.location)
        if principe and name == principe[0].name:  # na simulação o Location ainda não foi renomeado
            return RAP
        return name
