"""
Colunas extra na exportação dos agregados do programa (groupBeneficiaryExport, módulo social_protection).

O Group não tem o chefe como campo (só a relação inversa GroupIndividual com papel HEAD), e a exportação
do core só aceita campos directos. Por isso o nome do chefe é acrescentado por um patch, registado em
social_protection.schema.Query.export_patches['group_beneficiary'] no arranque do payroll.

Colunas acrescentadas (quando a exportação inclui "group.id"); o título de cada uma vem de fieldsColumns,
como nas outras, ex.: {"group__head_name": "Chefe do agregado", "group__nib": "NIB"}:
    group__head_name — nome do chefe (membro activo com papel HEAD);
    group__nib, group__pan, group__subconta — dados bancários do titular do agregado (membro activo
        destinatário PRIMARY), os mesmos que o pagamento BISTP usa;
    group__localidade — localidade do agregado no CSU 2026 (o distrito é "group.location.name").
"""
import logging

logger = logging.getLogger(__name__)

HEAD_NAME_COLUMN = 'group__head_name'
BANK_COLUMNS = ('group__nib', 'group__pan', 'group__subconta')
LOCALITY_COLUMN = 'group__localidade'


def patch_group_head_name(df):
    if 'group__id' not in df.columns or HEAD_NAME_COLUMN in df.columns:
        return df

    from individual.models import GroupIndividual
    from payroll import csu2026

    group_ids = [g for g in df['group__id'].dropna().unique()]
    heads = {}
    for group_id, first_name, last_name in (GroupIndividual.objects
                                            .filter(group_id__in=group_ids, role=GroupIndividual.Role.HEAD,
                                                    is_deleted=False)
                                            .order_by('date_created')
                                            .values_list('group_id', 'individual__first_name',
                                                         'individual__last_name')):
        heads.setdefault(str(group_id), csu2026.display_name(first_name, last_name))

    df[HEAD_NAME_COLUMN] = df['group__id'].map(lambda group_id: heads.get(str(group_id)))
    return df


def _text(value):
    return str(value).strip() if value not in (None, '') else None


def patch_group_bank_details(df):
    if 'group__id' not in df.columns or BANK_COLUMNS[0] in df.columns:
        return df

    from individual.models import GroupIndividual

    group_ids = [g for g in df['group__id'].dropna().unique()]
    accounts = {}
    for gi in (GroupIndividual.objects
               .filter(group_id__in=group_ids, recipient_type=GroupIndividual.RecipientType.PRIMARY,
                       is_deleted=False, individual__is_deleted=False)
               .select_related('individual').order_by('date_created')):
        json_ext = gi.individual.json_ext or {}
        # NIB pela mesma ordem do StrategyBistpPayment no envio
        nib = json_ext.get('NIB') or json_ext.get('nib') or getattr(gi.individual, 'nib', None)
        accounts.setdefault(str(gi.group_id), (_text(nib), _text(json_ext.get('pan')),
                                               _text(json_ext.get('subconta'))))

    for position, column in enumerate(BANK_COLUMNS):
        df[column] = df['group__id'].map(
            lambda group_id: (accounts.get(str(group_id)) or (None,) * len(BANK_COLUMNS))[position])
    return df


def patch_group_locality(df):
    if 'group__id' not in df.columns or LOCALITY_COLUMN in df.columns:
        return df

    from individual.models import Group
    from payroll import csu2026

    group_ids = [g for g in df['group__id'].dropna().unique()]
    localities = {}
    for group_id, json_ext in Group.objects.filter(id__in=group_ids).values_list('id', 'json_ext'):
        json_ext = json_ext or {}
        localities[str(group_id)] = csu2026.as_text(
            json_ext.get(csu2026.DISPLAY_LOCALITY)
            or (json_ext.get('csu2026_agregado') or {}).get('localidade')) or None

    df[LOCALITY_COLUMN] = df['group__id'].map(lambda group_id: localities.get(str(group_id)))
    return df


def register_export_patches():
    try:
        from social_protection.schema import Query
    except ImportError:  # social_protection não instalado
        return
    patches = Query.export_patches.setdefault('group_beneficiary', [])
    for patch in (patch_group_head_name, patch_group_bank_details, patch_group_locality):
        if patch not in patches:
            patches.append(patch)
