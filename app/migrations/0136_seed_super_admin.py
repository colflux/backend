from django.db import migrations

# IDs confirmados con el usuario (2026-12-06): Viviana Bautista y la cuenta
# de servicio colflux-admin pasan a super_admin; el resto de los admin
# actuales queda en `admin` (ver tasks/inprogress/super-admin-admin-entidad.md
# en el repo `context`).
IDS_SUPER_ADMIN = [3, 9]


def subir_a_super_admin(apps, schema_editor):
    Usuario = apps.get_model("app", "Usuario")
    Usuario.objects.filter(id__in=IDS_SUPER_ADMIN, nivel="admin").update(nivel="super_admin")


def bajar_a_admin(apps, schema_editor):
    Usuario = apps.get_model("app", "Usuario")
    Usuario.objects.filter(id__in=IDS_SUPER_ADMIN, nivel="super_admin").update(nivel="admin")


class Migration(migrations.Migration):

    dependencies = [
        ("app", "0135_alter_solicitudnivel_nivel_solicitado_and_more"),
    ]

    operations = [
        migrations.RunPython(subir_a_super_admin, bajar_a_admin),
    ]
