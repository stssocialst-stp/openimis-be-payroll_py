"""
Management command: corrigir_agregados_csu_2026

Corrige os agregados do CSU 2026 já importados, sem reimportar (pedido DPSSF de 02/12/2026):

    Chefe     agregado do PFV (GroupBeneficiary activo): o titular (PRIMARY) é o chefe;
              restantes: a pessoa indicada em mm1 no CSU (--csu). O chefe anterior fica como
              OTHER RELATIVE e entrega os dados do agregado (csu2026_agregado, PMT) ao novo chefe.
              mm1 vazio ou sem correspondência única → o chefe não muda e o agregado é sinalizado.
    Local     agregado do CSU sem localização de distrito recebe o distrito do CSU
              (csu2026_agregado.distrito), como na importação; os membros sem localização também.
    Ecrãs     cada membro recebe nome, vulgo (E2 do CSU), num_doc_id (BI) e distrito
              (distrito da localização do agregado).
    PMT       o chefe recebe o PMT do ficheiro "CSU_2026 original" (--pmt, colunas _index e
              pmt26). Agregado sem valor fica sem a chave (o ecrã mostra 'undefined').

O chefe e o PMT só mudam nos agregados com dados do CSU (json_ext.csu2026_agregado); os campos
dos ecrãs são preenchidos em todos os agregados activos. Nada é apagado; pode correr mais do que
uma vez (o que já está certo não é gravado de novo).

Uso:
    python manage.py corrigir_agregados_csu_2026 --csu CSU.xlsx --pmt "CSU_2026 original.xlsx" \\
        --benefit-plan-id <uuid PFV> --dry-run --relatorio correccao.csv
"""
import csv
import logging
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from payroll import csu2026, csu2026_agregado

logger = logging.getLogger(__name__)

PROGRESS_EVERY = 1000


class _DryRunRollback(Exception):
    pass


class Command(BaseCommand):
    help = 'Corrige chefe, campos dos ecrãs (nome, vulgo, BI, distrito) e PMT dos agregados do CSU 2026'

    def add_arguments(self, parser):
        parser.add_argument('--csu', type=str, default=None,
                            help='Ficheiro XLSX do CSU 2026 usado na importação (coluna mm1)')
        parser.add_argument('--pmt', type=str, default=None,
                            help='Ficheiro "CSU_2026 original" (XLSX) com _index e pmt26')
        parser.add_argument('--benefit-plan-id', type=str, default=None,
                            help='BenefitPlan do PFV; sem ele, qualquer GroupBeneficiary activo')
        parser.add_argument('--dry-run', action='store_true', default=False,
                            help='Simula e desfaz no fim de cada agregado')
        parser.add_argument('--username', type=str, default='admin',
                            help='Username openIMIS para auditoria (default: admin)')
        parser.add_argument('--index', type=str, nargs='*', default=None,
                            help='Corrigir só estes INDEX do CSU')
        parser.add_argument('--relatorio', type=str, default=None,
                            help='Exportar as alterações e sinalizações para este CSV')

    def handle(self, *args, **options):
        from core.models import User
        from individual.models import Group

        user = User.objects.filter(username=options['username']).first()
        if user is None:
            raise CommandError(f"Utilizador openIMIS não encontrado: {options['username']}")
        try:
            head_names = csu2026.read_head_names(options['csu']) if options['csu'] else None
            pmt = csu2026.read_pmt_file(options['pmt']) if options['pmt'] else None
        except csu2026.CsuFileError as exc:
            raise CommandError(str(exc))
        titular_ids = csu2026_agregado.pfv_titular_ids(options['benefit_plan_id'])
        locations = csu2026.build_district_cache()

        groups = Group.objects.filter(is_deleted=False).select_related('location').order_by('code')
        if options['index']:
            groups = groups.filter(json_ext__csu2026_agregado__index__in=[str(i) for i in options['index']])
        total = groups.count()

        dry_run = options['dry_run']
        self.stdout.write(f"[correcção] dry-run    : {dry_run}")
        self.stdout.write(f"[correcção] agregados  : {total}")
        self.stdout.write(f"[correcção] mm1        : {'sim' if head_names is not None else 'NÃO (--csu em falta)'}")
        self.stdout.write(f"[correcção] PMT        : {len(pmt) if pmt is not None else 'NÃO (--pmt em falta)'}")
        self.stdout.write(f"[correcção] titulares PFV: {len(titular_ids)}")
        self.stdout.write(f"[correcção] distritos  : {len(locations)} de {len(csu2026.DISTRICT_ALIASES)} "
                          f"encontrados no sistema")

        report = _Report()
        for position, group in enumerate(groups.iterator(), start=1):
            rows, counts = [], Counter()
            try:
                with transaction.atomic():
                    self._fix_group(group, user, head_names, pmt, titular_ids, locations, rows, counts)
                    if dry_run:
                        raise _DryRunRollback()
            except _DryRunRollback:
                report.add(rows, counts)
            except Exception as exc:
                logger.exception("[corrigir_agregados_csu_2026] agregado %s", group.code)
                report.add([('ERRO', group.code, '', str(exc))], Counter(erros=1))
            else:
                report.add(rows, counts)
            if position % PROGRESS_EVERY == 0:
                self.stdout.write(f"[correcção] {position}/{total}")

        report.print(self.stdout, self.style, dry_run)
        if options['relatorio']:
            report.export(options['relatorio'])
            self.stdout.write(f"[correcção] Relatório exportado para {options['relatorio']}")

    def _fix_group(self, group, user, head_names, pmt, titular_ids, locations, rows, counts):
        from individual.models import GroupIndividual

        csu_data = (group.json_ext or {}).get('csu2026_agregado')
        index = csu2026.as_text((csu_data or {}).get('index'))

        def row(kind, detail):
            rows.append((kind, group.code, index, detail))
            counts[kind] += 1

        gis = [gi for gi in GroupIndividual.objects.filter(group=group, is_deleted=False)
               .select_related('individual', 'individual__location') if not gi.individual.is_deleted]
        current = next((gi for gi in gis if gi.role == GroupIndividual.Role.HEAD), None)

        # 1. Chefe (só agregados do CSU)
        wanted, source = (self._wanted_head(gis, index, head_names, titular_ids, row)
                          if csu_data else (None, None))
        changed = False
        if wanted is not None and wanted is not current:
            changed = True
            previous = current.individual if current else None
            csu2026_agregado.change_head(gis, wanted, user=user)
            new = wanted.individual
            pending = sum(1 for gi in gis if csu2026.PENDING_RELATION_KEY in (gi.individual.json_ext or {}))
            counts['membros com parentesco por validar'] += pending
            row(f"chefe alterado ({source})",
                f"{csu2026.display_name(previous.first_name, previous.last_name) if previous else '—'} → "
                f"{csu2026.display_name(new.first_name, new.last_name)}"
                f"{f'; chefe anterior passa a {current.role}' if current else ''}"
                f"; {pending} membro(s) com parentesco por validar")
            current = wanted

        # 2. Localização: agregado do CSU sem distrito recebe o distrito do CSU, como na importação
        district = csu2026.district_name(group.location)
        if district is None and csu_data:
            found = locations.get(csu2026.normalize_key(csu_data.get('distrito')))
            if found is not None:
                group.location = found
                group.save(user=user)
                district = csu2026.district_name(found)
                row('localização atribuída', f"{csu_data.get('distrito')} → {found.name}")
                changed = True
        if district is None:
            row('sem distrito', 'agregado sem localização de distrito')

        # 3. Campos dos ecrãs e PMT
        with_pmt = pmt is not None and bool(csu_data)
        value = pmt.get(index) if with_pmt else None
        if with_pmt and value is None:
            counts['agregados CSU sem PMT'] += 1
        for gi in gis:
            individual = gi.individual
            json_ext = dict(individual.json_ext or {})
            csu2026.apply_display_fields(json_ext, first_name=individual.first_name,
                                         last_name=individual.last_name, district=district)
            if with_pmt:
                if gi is current and value is not None:
                    json_ext[csu2026.PMT_KEY] = value
                else:
                    json_ext.pop(csu2026.PMT_KEY, None)
            moved = individual.location_id is None and group.location_id is not None
            if json_ext != (individual.json_ext or {}) or moved:
                individual.json_ext = json_ext
                if moved:
                    individual.location = group.location
                individual.save(user=user)
                counts['membros actualizados'] += 1
                changed = True

        # O Group recebe a cópia do json_ext do chefe (só quando algo mudou)
        if changed:
            csu2026_agregado.align_group(group, user)
        counts['agregados do CSU' if csu_data else 'agregados sem dados do CSU'] += 1

    def _wanted_head(self, gis, index, head_names, titular_ids, row):
        """(GroupIndividual que deve ser chefe, motivo), ou (None, None) se fica como está."""
        titulars = [gi for gi in gis if gi.individual_id in titular_ids]
        if titulars:
            return titulars[0], 'titular PFV'
        if head_names is None:
            return None, None
        wanted = csu2026.normalize_name(head_names.get(index))
        if not wanted:
            row('mm1 vazio', 'o chefe não muda')
            return None, None
        named = [gi for gi in gis
                 if csu2026.person_name_key(gi.individual.first_name, gi.individual.last_name) == wanted]
        if len(named) > 1:
            # Homónimos: fica o que é chefe no F1 do CSU (validação DPSSF, INDEX 5871)
            f1_heads = [gi for gi in named if csu2026.is_head_relation(csu2026_agregado.relation(gi))]
            if len(f1_heads) == 1:
                return f1_heads[0], 'mm1 (homónimo chefe no F1)'
        if len(named) != 1:
            row('mm1 sem correspondência',
                f"'{head_names.get(index)}' corresponde a {len(named)} membros; o chefe não muda")
            return None, None
        return named[0], 'mm1'


class _Report:
    def __init__(self):
        self.counts = Counter()
        self.rows = []

    def add(self, rows, counts):
        self.rows.extend(rows)
        self.counts.update(counts)

    def print(self, out, style, dry_run):
        out.write("")
        out.write("=" * 70)
        for kind, count in sorted(self.counts.items()):
            out.write(f"{kind:<36}: {count}")
        if dry_run:
            out.write(style.WARNING("MODO DRY-RUN — nenhuma alteração foi guardada"))
        listed = [r for r in self.rows if r[0] not in ('membros actualizados', 'localização atribuída')]
        for kind, code, index, detail in listed:
            painter = style.ERROR if kind == 'ERRO' else style.WARNING
            out.write(painter(f"  {kind}: NIA {code} (INDEX {index}) — {detail}"))

    def export(self, path):
        with open(path, 'w', encoding='utf-8-sig', newline='') as handle:
            writer = csv.writer(handle, delimiter=';')
            writer.writerow(['tipo', 'NIA', 'INDEX', 'detalhe'])
            writer.writerows(self.rows)
