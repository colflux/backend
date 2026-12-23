import django
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "colflux.settings")
django.setup()

from django.test import RequestFactory
from django.core.files.uploadedfile import SimpleUploadedFile
from app.models.datos import FuenteDatos, CargaArchivo
from app.models.proyecto import Proyecto
from app.api.etl.views import (
    upload_archivo, _poblar_bronce, _crear_mapeos_automaticos_bronce, _validar_y_promover_bronce,
)
proyecto = Proyecto.objects.get(nombre="TEST-bronce-temporal-borrar")

fuente = FuenteDatos.objects.create(
    proyecto=proyecto, nombre="MOM_plantilla_test_sistema_ref_fix.xlsx",
    metodologia="mom", tipo="xlsx", estado="pendiente",
)

with open("/tmp/MOM_plantilla.xlsx", "rb") as f:
    contenido = f.read()

rf = RequestFactory()
upload = SimpleUploadedFile("MOM_plantilla_test_vereda_fix.xlsx", contenido, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
request = rf.post(f"/api/etl/fuentes/{fuente.id}/upload/", {"archivo": upload})
request.META["HTTP_AUTHORIZATION"] = "Token 5d02f39392dd895c2a9e26bfe8a7ffb799dcb3fa"
resp = upload_archivo(request, fuente.id)
print("upload_archivo status:", resp.status_code, resp.content[:500])

fuente.refresh_from_db()
carga = CargaArchivo.objects.filter(fuente=fuente).order_by("-id").first()
print("carga id:", carga.id, "hojas:", list((carga.hojas or {}).keys()))

_poblar_bronce(carga)
from app.models.datos import FilaBronce
print("filas bronce por hoja:", {h: FilaBronce.objects.filter(carga=carga, hoja=h).count() for h in (carga.hojas or {}).keys()})

_crear_mapeos_automaticos_bronce(carga)
print("mapeos creados:", carga.mapeos.count())

resultado = _validar_y_promover_bronce(carga)
print("RESULTADO:", resultado)
