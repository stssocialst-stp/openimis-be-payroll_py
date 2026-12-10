"""
Management command: registar_obito

Regista o óbito de um membro de um agregado (pedido DPSSF de 10/12/2026, agregado XN8GE8):
    - o Individual fica com json_ext.obito (data, se indicada, referência e data do registo);
    - a ligação ao agregado (GroupIndividual) é eliminada de forma lógica (is_deleted), por isso a
      pessoa deixa de ser membro activo do agregado;
    - nada é apagado: o Individual, o histórico e os pagamentos anteriores mantêm-se.

O chefe do agregado não pode ser registado: muda-se primeiro o chefe (por exemplo com a lista de
pagamento em import_beneficiarios_excel), para que os dados do agregado passem para o novo chefe.

Uso:
    python manage.py registar_obito --nia XN8GE8 --bi 234969 --referencia "Email DPSSF 10/12/2026" --dry-run
    python manage.py registar_obito --nia XN8GE8 --nome "Piquinina da Graça Esteves" --data 2026-11-30 \\
        --referencia "Email DPSSF 10/12/2026"
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from payroll import csu2026, csu2026_agregado


class _DryRunRollback(Exception):
    pass


class Command(BaseCommand):
    help = 'Regista o óbito de um membro: deixa de ser membro activo do agregado, sem apagar o histórico'

    def add_arguments(self, parser):
        parser.add_argument('--nia', required=True, help='NIA (código) do agregado')
        parser.add_argument('--bi', default=None, help='BI do membro')
        parser.add_argument('--nome', default=None, help='Nome completo do membro (se não tiver BI)')
        parser.add_argument('--data', default=None, help='Data do óbito (AAAA-MM-DD), se conhecida')
        parser.add_argument('--referencia', required=True, help='Origem da informação (ex.: email DPSSF)')
        parser.add_argument('--username', default='admin', help='Username openIMIS para auditoria')
        parser.add_argument('--dry-run', action='store_true', default=False, help='Simula sem gravar')

    def handle(self, *args, **options):
        from core.models import User
        from individual.models import Group, GroupIndividual

        if not options['bi'] and not options['nome']:
            raise CommandError("Indique --bi ou --nome")
        death_date = None
        if options['data']:
            try:
                death_date = date.fromisoformat(options['data'])
            except ValueError:
                raise CommandError(f"Data inválida: {options['data']} (use AAAA-MM-DD)")
        user = User.objects.filter(username=options['username']).first()
        if user is None:
            raise CommandError(f"Utilizador openIMIS não encontrado: {options['username']}")

        groups = list(Group.objects.filter(code=options['nia'], is_deleted=False)[:2])
        if len(groups) != 1:
            raise CommandError(f"Agregado activo com NIA {options['nia']}: {len(groups)} encontrado(s)")
        group = groups[0]

        gis = csu2026_agregado.active_members(group)
        try:
            gi = csu2026_agregado.find_member(gis, bi=options['bi'], name=options['nome'])
        except csu2026_agregado.MemberNotFound as exc:
            raise CommandError(str(exc))
        individual = gi.individual
        name = csu2026.display_name(individual.first_name, individual.last_name)
        if gi.role == GroupIndividual.Role.HEAD:
            raise CommandError(f"{name} é o chefe do agregado {group.code}: mude primeiro o chefe")

        dry_run = options['dry_run']
        try:
            with transaction.atomic():
                csu2026_agregado.register_death(group, gi, death_date=death_date,
                                                reference=options['referencia'], user=user)
                if dry_run:
                    raise _DryRunRollback()
        except _DryRunRollback:
            pass

        prefix = '[DRY-RUN] ' if dry_run else ''
        self.stdout.write(self.style.SUCCESS(
            f"{prefix}Óbito registado: {name} deixa de ser membro activo do agregado {group.code} "
            f"(papel anterior: {gi.role}; membros activos restantes: {len(gis) - 1})"
        ))
