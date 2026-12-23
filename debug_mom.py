import django, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "colflux.settings")
django.setup()
from app.models.datos import FilaBronce, CeldaBronce, CargaArchivo

carga = CargaArchivo.objects.get(pk=380)
invalidas = FilaBronce.objects.filter(carga=carga, hoja="MOM Metadato", estado="invalido")
print("invalidas:", invalidas.count())
from collections import Counter
c = Counter()
from collections import Counter
cnt = Counter()
for fila in invalidas:
    for celda in CeldaBronce.objects.filter(fila=fila).exclude(error__isnull=True).exclude(error=""):
        cnt[(celda.columna, celda.error)] += 1
for k, v in cnt.most_common(20):
    print(v, k)
