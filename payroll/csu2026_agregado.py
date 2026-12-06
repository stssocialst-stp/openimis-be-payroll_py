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
    new_head_gi passa a HEAD e o chefe anterior entrega-lhe os dados do agregado. Parentesco
    (validação DPSSF de 05/12/2026), em relação ao chefe do CSU (F1), a quem foi declarado:
      - o chefe do CSU recebe o papel em relação ao novo chefe quando é seguro (cônjuge, pai/mãe,
        avô/avó, filho/a, irmão/ã); senão FORMER_HEAD_ROLE, marcado para validação;
      - os outros membros ficam com o parentesco do CSU, marcado para validação, porque foi
        declarado em relação ao chefe do CSU. A marca sai quando o chefe volta a ser o do CSU.
    Grava só o que muda e devolve True se o chefe mudou. O chamador alinha o Group depois.
    """
    from individual.models import GroupIndividual

    old_heads = [gi for gi in group_individuals
                 if gi.role == GroupIndividual.Role.HEAD and gi.id != new_head_gi.id]
    if new_head_gi.role == GroupIndividual.Role.HEAD and not old_heads:
        return False

    save_kwargs = {'user': user} if user is not None else {'username': username}
    new_head = new_head_gi.individual
    new_json = dict(new_head.json_ext or {})
    new_json.pop(csu2026.PENDING_RELATION_KEY, None)

    reference = next((gi for gi in group_individuals if csu2026.is_head_relation(relation(gi))), None)
    if reference is None and len(old_heads) == 1:
        reference = old_heads[0]
    reference_name = (csu2026.display_name(reference.individual.first_name, reference.individual.last_name)
                      if reference is not None else '')

    def wanted_role(gi):
        """(papel, marca de parentesco por validar) de um membro que não é o novo chefe."""
        own_relation = relation(gi)
        pending = csu2026.pending_relation(own_relation, reference_name) if own_relation else None
        if gi.id == getattr(reference, 'id', None):
            role = csu2026.former_head_role(relation(new_head_gi), _sex(gi))
            return (role, None) if role else (csu2026.FORMER_HEAD_ROLE, pending)
        role = csu2026.role_for(own_relation, _sex(gi)) if own_relation else gi.role
        if role == GroupIndividual.Role.HEAD:
            role = csu2026.FORMER_HEAD_ROLE
        return role, (None if new_head_gi.id == getattr(reference, 'id', None) else pending)

    # Os outros membros mudam primeiro, para nunca haver dois HEAD
    old_head_ids = {gi.id for gi in old_heads}
    for gi in group_individuals:
        if gi.id == new_head_gi.id:
            continue
        role, pending = wanted_role(gi)
        individual = gi.individual
        json_ext = dict(individual.json_ext or {})
        if gi.id in old_head_ids:
            for key in HOUSEHOLD_KEYS:
                if key in json_ext:
                    new_json.setdefault(key, json_ext.pop(key))
        if pending:
            json_ext[csu2026.PENDING_RELATION_KEY] = pending
        else:
            json_ext.pop(csu2026.PENDING_RELATION_KEY, None)
        if json_ext != (individual.json_ext or {}):
            individual.json_ext = json_ext
            individual.save(**save_kwargs)
        if gi.role != role:
            gi.role = role
            gi.save(**save_kwargs)

    new_head.json_ext = new_json
    new_head.save(**save_kwargs)
    new_head_gi.role = GroupIndividual.Role.HEAD
    new_head_gi.save(**save_kwargs)
    return True


def relation(gi):
    """Parentesco F1 do CSU (em relação ao chefe do CSU); '' se o membro não veio do CSU."""
    return ((gi.individual.json_ext or {}).get('csu2026') or {}).get('parentesco') or ''


def _sex(gi):
    return (gi.individual.json_ext or {}).get('sexo')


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
