"""
Regras do agregado do CSU 2026 que mexem na base de dados, partilhadas por import_csu_2026,
import_beneficiarios_excel e corrigir_agregados_csu_2026.

Pedido DPSSF de 02/12/2026:
    - nos agregados do PFV, o chefe é o beneficiário (titular da lista de pagamento, PRIMARY);
    - nos restantes, o chefe é a pessoa indicada em mm1 no CSU;
    - o chefe anterior passa a FORMER_HEAD_ROLE e os dados do agregado (csu2026_agregado, PMT)
      passam para o novo chefe, porque o Group recebe uma cópia do json_ext do chefe.
"""
from payroll import csu2026

# Chaves do agregado guardadas no json_ext do chefe
HOUSEHOLD_KEYS = ('csu2026_agregado', csu2026.PMT_KEY)


def pfv_titular_ids(benefit_plan_id=None):
    """Individuals PRIMARY em agregados com GroupBeneficiary activo (do plano indicado, se houver)."""
    from individual.models import GroupIndividual
    from social_protection.models import GroupBeneficiary

    beneficiaries = GroupBeneficiary.objects.filter(is_deleted=False)
    if benefit_plan_id:
        beneficiaries = beneficiaries.filter(benefit_plan_id=benefit_plan_id)
    return set(
        GroupIndividual.objects.filter(
            is_deleted=False,
            recipient_type=GroupIndividual.RecipientType.PRIMARY,
            group_id__in=beneficiaries.values('group_id'),
        ).values_list('individual_id', flat=True)
    )


def change_head(group_individuals, new_head_gi, *, user=None, username=None):
    """
    new_head_gi passa a HEAD; os outros HEAD passam a FORMER_HEAD_ROLE e entregam-lhe os dados do
    agregado. Grava só o que muda e devolve True se o chefe mudou. O chamador alinha o Group depois
    (update_json_ext_for_group).
    """
    from individual.models import GroupIndividual

    old_heads = [gi for gi in group_individuals
                 if gi.role == GroupIndividual.Role.HEAD and gi.id != new_head_gi.id]
    if new_head_gi.role == GroupIndividual.Role.HEAD and not old_heads:
        return False

    save_kwargs = {'user': user} if user is not None else {'username': username}
    new_head = new_head_gi.individual
    new_json = dict(new_head.json_ext or {})
    # O chefe antigo muda primeiro, para nunca haver dois HEAD
    for gi in old_heads:
        old_head = gi.individual
        old_json = dict(old_head.json_ext or {})
        for key in HOUSEHOLD_KEYS:
            if key in old_json:
                new_json.setdefault(key, old_json.pop(key))
        old_head.json_ext = old_json
        old_head.save(**save_kwargs)
        gi.role = csu2026.FORMER_HEAD_ROLE
        gi.save(**save_kwargs)

    new_head.json_ext = new_json
    new_head.save(**save_kwargs)
    new_head_gi.role = GroupIndividual.Role.HEAD
    new_head_gi.save(**save_kwargs)
    return True


def align_group(group, user):
    """Copia o json_ext do chefe para o Group e actualiza head/members/primary."""
    from individual.models import Group
    from individual.services import GroupAndGroupIndividualAlignmentService

    group = Group.objects.get(id=group.id)
    GroupAndGroupIndividualAlignmentService(user).update_json_ext_for_group(group)
    # O serviço copia o json_ext do chefe para group.json_ext, mas só grava quando muda o chefe, os
    # membros ou o destinatário; sem isto, um campo novo do chefe não chegava ao Group (exportação)
    stored = Group.objects.filter(id=group.id).values_list('json_ext', flat=True).first()
    if stored != group.json_ext:
        group.save(update_fields=['json_ext'], user=user)
    return group
