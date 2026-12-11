"""
Colunas extra na exportação dos agregados do programa (groupBeneficiaryExport, módulo social_protection).

O Group não tem o chefe como campo (só a relação inversa GroupIndividual com papel HEAD), e a exportação
do core só aceita campos directos. Por isso o nome do chefe é acrescentado por um patch, registado em
social_protection.schema.Query.export_patches['group_beneficiary'] no arranque do payroll.

Coluna acrescentada (quando a exportação inclui "group.id"):
    group__head_name — nome do chefe (membro activo com papel HEAD). O título da coluna vem de
    fieldsColumns, como nas outras: {"group__head_name": "Chefe do agregado"}.
"""
import logging

logger = logging.getLogger(__name__)

HEAD_NAME_COLUMN = 'group__head_name'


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


def register_export_patches():
    try:
        from social_protection.schema import Query
    except ImportError:  # social_protection não instalado
        return
    patches = Query.export_patches.setdefault('group_beneficiary', [])
    if patch_group_head_name not in patches:
        patches.append(patch_group_head_name)
