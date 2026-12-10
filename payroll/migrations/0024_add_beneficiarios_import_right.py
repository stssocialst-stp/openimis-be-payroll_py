from django.db import migrations

# Direito «Carregar lista de pagamento» (POST /api/payroll/beneficiarios/importar/): permite à DPSSF carregar
# a lista mensal sem ser is_staff. Atribuído ao administrador; os perfis da DPSSF recebem-no no ecrã de perfis.
rolerights = {
    'IMIS Administrator': ['208001'],
}


def add_rights(apps, schema_editor):
    role_model = apps.get_model("core", "role")
    role_right_model = apps.get_model("core", "roleright")
    for role_name, rights in rolerights.items():
        role = role_model.objects.filter(name=role_name, validity_to__isnull=True).first()
        if role is None:
            continue
        for right_id in rights:
            if not role_right_model.objects.filter(validity_to__isnull=True, role=role, right_id=right_id).exists():
                role_right_model.objects.create(role=role, right_id=right_id, audit_user_id=1)


class Migration(migrations.Migration):
    dependencies = [
        ('payroll', '0023_payroll_payment_date'),
    ]

    operations = [
        migrations.RunPython(add_rights, migrations.RunPython.noop),
    ]
